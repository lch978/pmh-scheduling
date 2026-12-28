"""Unified request page integration tests against a disposable database."""

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from io import BytesIO
import json
from threading import Barrier
import unittest
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
from openpyxl import load_workbook

import test_workspace_api as fixtures
import request_calendar
import helper


class RequestCalendarTests(unittest.TestCase):
    def setUp(self):
        self.case = fixtures.WorkspaceApiTests(methodName="runTest")
        self.case.setUp()
        self.addCleanup(self.case.doCleanups)
        self.client = self.case.client
        self.token = self.case.get_token()

    def requests(self):
        with self.case.engine.connect() as connection:
            return connection.execute(text(
                "SELECT request_type,date FROM surgeon_availability ORDER BY date, request_type"
            )).all()

    def snapshot(self, surgeon=1, **headers):
        return self.client.get(f"/cohort_availability_data?start=2027-02-01&end=2027-03-01&surgeon_id={surgeon}",
                               headers=headers)

    def versions(self, surgeon=1):
        return json.dumps(self.snapshot(surgeon).get_json()["selected"]["versions"])

    def submit(self, dates, *, headers=None, **fields):
        data = {"surgeon_id": 1, "request_type": "study_leave", "selected_dates": json.dumps(dates),
                "year": 2027, "month": 2, "cohort": "g2", "csrf_token": self.token}
        if "expected_versions" not in fields:
            data["expected_versions"] = self.versions(fields.get("surgeon_id", 1))
        return self.client.post("/availability", data={**data, **fields}, headers=headers)

    def remove(self, *entries, expected=None, headers=None):
        return self.client.post("/delete_availability", data={
            "surgeon_id": 1, "year": 2027, "month": 2, "csrf_token": self.token,
            "expected_versions": self.versions() if expected is None else expected,
            "delete_requests": json.dumps(entries),
        }, headers=headers)

    def test_refresh_is_conditional_and_sees_another_surgeon_and_next_month_leave(self):
        before = self.snapshot()
        headers = {"If-None-Match": before.headers["ETag"]}
        unchanged = self.snapshot(**headers)
        self.assertEqual((unchanged.status_code, unchanged.data), (304, b""))
        self.submit(["2027-03-01"], surgeon_id=2)
        changed = self.snapshot(**headers)
        self.assertEqual(changed.status_code, 200)
        data = changed.get_json()
        self.assertEqual(data["days"]["2027-02-28"]["g1"]["available_ids"], [1])
        self.assertEqual(data["selected"]["versions"], {})

    def test_stale_batches_are_atomic_and_disjoint_edits_can_proceed(self):
        ajax = {"Accept": "application/json"}
        old = self.versions()
        self.submit(["2027-02-10"])
        attempt = self.submit(["2027-02-09", "2027-02-17"], request_type="no_call",
                              expected_versions=old, headers=ajax)
        self.assertEqual(attempt.status_code, 409)
        self.assertIn("2027-02-09", attempt.get_json()["error"])
        self.assertEqual(self.submit(["2027-02-17"], expected_versions=old, headers=ajax).status_code, 200)
        self.assertEqual(self.submit(["2027-02-19"], expected_versions="", headers=ajax).status_code, 409)
        self.assertEqual(self.requests(), [("study_leave", "2027-02-10"), ("study_leave", "2027-02-17")])

    def test_concurrent_editors_cannot_both_commit_against_the_same_snapshot(self):
        ready = Barrier(2)

        def submit(kind):
            client = self.case.app.test_client()
            token = self.case.get_token(client)
            original = client.get("/cohort_availability_data?start=2027-02-01&end=2027-03-01&surgeon_id=1")
            versions = original.get_json()["selected"]["versions"]
            ready.wait(timeout=10)
            return client.post("/availability", data={
                "surgeon_id": 1, "request_type": kind, "selected_dates": '["2027-02-10"]',
                "csrf_token": token, "expected_versions": json.dumps(versions),
            }, headers={"Accept": "application/json"}).status_code

        with ThreadPoolExecutor(2) as pool:
            self.assertEqual(sorted(pool.map(submit, ("study_leave", "no_call"))), [200, 409])
        self.assertEqual(len(self.requests()), 1)

    def test_old_removal_cannot_delete_recreated_leave_or_hide_its_no_call(self):
        self.submit(["2027-02-10"])
        old = self.versions()
        leave = {"reqType": "study_leave", "start": "2027-02-10", "end": "2027-02-10"}
        self.remove(leave)
        self.submit(["2027-02-10"])
        for entry in (leave, self.automatic("2027-02-09", "study_leave")):
            self.assertEqual(self.remove(entry, expected=old, headers={"Accept": "application/json"}).status_code, 409)
        self.assertEqual(self.snapshot().get_json()["selected"]["automatic"][0]["date"], "2027-02-09")

    def test_upgrade_retains_removed_auto_no_call_and_enforces_unique_requests(self):
        insert = text("INSERT INTO surgeon_availability (surgeon_id,date,request_type) "
                      "VALUES (1,'2027-02-10','study_leave')")
        with self.case.engine.begin() as db:
            db.exec_driver_sql("DROP INDEX uq_availability_surgeon_date_type")
            for copy in range(3):
                row_id = db.execute(insert).lastrowid
                if copy:
                    db.execute(text("INSERT INTO global_config (key,value) VALUES (:key,'1')"),
                               {"key": helper.AUTO_NO_CALL_REMOVED + str(row_id)})
            db.exec_driver_sql("INSERT INTO surgeon_availability (surgeon_id,date,request_type) "
                               "VALUES (1,'2027-02-10','no_call')")
            helper.ensure_unique_availability(db)
            helper.ensure_unique_availability(db)
            self.assertEqual(db.execute(text("SELECT COUNT(*) FROM global_config WHERE key LIKE :prefix"),
                                        {"prefix": helper.AUTO_NO_CALL_REMOVED + "%"}).scalar_one(), 1)
        self.assertEqual(self.requests(), [("no_call", "2027-02-10"), ("study_leave", "2027-02-10")])
        self.assertFalse(self.snapshot().get_json()["selected"]["automatic"])
        with self.assertRaises(IntegrityError), self.case.engine.begin() as db:
            db.execute(insert)

    def test_health_ping_does_not_read_database(self):
        with patch.object(helper.ENGINE, "connect", side_effect=AssertionError("unneeded database access")):
            self.assertEqual(self.client.get("/healthz").status_code, 204)

    @staticmethod
    def automatic(day, source):
        return {"reqType": "automatic", "start": day, "end": day, "sourceType": source}

    def test_remove_automatic_no_call_keeps_leave_and_explicit_request(self):
        self.case.insert_leave_and_independent_no_call()
        entries = [self.automatic("2027-01-31", "unavailable"),
                   self.automatic("2027-02-04", "study_leave")]
        for _ in range(2):
            self.assertEqual(self.remove(*entries).status_code, 302)
        # Resubmitting existing leave is idempotent and keeps the same override.
        self.submit(["2027-02-05"])
        self.assertEqual(self.requests(), [("no_call", "2027-01-31"), ("unavailable", "2027-02-01"),
                                           ("study_leave", "2027-02-05")])
        self.assertEqual(self.case.availability_context()["automatic_no_calls"], [])
        days = self.client.get("/cohort_availability_data?start=2027-02-04&end=2027-02-06").get_json()["days"]
        self.assertIn(1, days["2027-02-04"]["g1"]["available_ids"])
        self.assertNotIn(1, days["2027-02-05"]["g1"]["available_ids"])
        self.case.login()
        context = self.client.get("/api/scheduling/context?year=2027&month=2").get_json()
        status = context["availability_status"]
        self.assertEqual(status["2027-01-31"]["1"]["label"], "No call")
        self.assertEqual(status["2027-02-04"]["1"]["status"], "available")
        self.assertEqual(status["2027-02-05"]["1"]["status"], "unavailable")
        self.assertFalse(any(key.startswith("auto-no-call-removed:") for key in context["config"]))

    def test_overrides_belong_only_to_existing_source_leave(self):
        auto = self.automatic("2027-02-28", "study_leave")
        self.remove(auto)
        self.submit(["2027-03-01"])
        self.submit(["2027-03-01"], request_type="unavailable")
        self.submit(["2027-03-01"], surgeon_id=2)
        self.assertEqual(len(self.case.availability_context()["automatic_no_calls"]), 2)
        self.remove(auto)
        entries = self.case.availability_context()["automatic_no_calls"]
        self.assertEqual([item["source_type"] for item in entries], ["unavailable"])
        self.remove({"reqType": "study_leave", "start": "2027-03-01", "end": "2027-03-01"},
                    self.automatic("2027-02-28", "unavailable"))
        self.assertEqual(self.case.availability_context()["automatic_no_calls"], [])
        days = self.client.get("/cohort_availability_data?start=2027-02-28&end=2027-03-01").get_json()["days"]
        self.assertEqual(days["2027-02-28"]["g1"]["available_ids"], [1])
        self.submit(["2027-03-01"])
        entries = self.case.availability_context()["automatic_no_calls"]
        self.assertEqual([item["source_type"] for item in entries], ["study_leave"])
        self.remove({"reqType": "unavailable", "start": "2027-03-01", "end": "2027-03-01"})
        with self.case.engine.connect() as connection:
            self.assertEqual(connection.execute(text(
                "SELECT COUNT(*) FROM global_config WHERE key LIKE 'auto-no-call-removed:%'"
            )).scalar_one(), 0)

    def test_invalid_auto_deletion_does_not_partially_remove_requests(self):
        self.submit(["2027-02-03"])
        auto = self.automatic("2027-02-02", "study_leave")
        for invalid in ({"sourceType": "no_call"}, {"end": "2027-02-03"}, {"sourceType": []}):
            self.remove(auto, {"reqType": "study_leave", "start": "2027-02-03", "end": "2027-02-03"},
                        {**auto, **invalid})
        self.assertEqual(self.requests(), [("study_leave", "2027-02-03")])
        self.assertEqual(len(self.case.availability_context()["automatic_no_calls"]), 1)

    def test_request_matrix_is_admin_only_and_month_must_be_valid(self):
        self.assertNotIn(b'rqExportForm', self.client.get("/availability").data)
        response = self.client.post("/export_requests", data={"csrf_token": self.token, "year": 2027, "month": 2})
        self.assertEqual(urlsplit(response.location).path, "/admin_login")
        self.case.login()
        self.assertIn(b'id="rqExportForm"', self.client.get("/availability").data)
        self.assertIn(b'id="exportRequestsButton"', self.client.get("/schedule_workspace").data)
        self.assertEqual(self.client.post("/export_requests").status_code, 400)
        response = self.client.post("/export_requests", data={"csrf_token": self.case.csrf_token, "year": 2027, "month": 13})
        self.assertEqual(urlsplit(response.location).path, "/availability")

    def test_excel_matrix_reflects_effective_requests_and_level_percentages(self):
        self.submit(["2027-02-04", "2027-02-05", "2027-03-01"])
        self.submit(["2027-02-10"], request_type="unavailable")
        self.submit(["2027-02-16"], request_type="no_call")
        self.remove(self.automatic("2027-02-09", "unavailable"))
        self.case.login()
        with self.case.capture_writes() as writes:
            response = self.client.post("/export_requests", data={
                "year": 2027, "month": 2, "csrf_token": self.case.csrf_token})
        self.assertEqual(writes, [])
        self.assertIn("requests_matrix_2027_02.xlsx", response.headers["Content-Disposition"])
        book = load_workbook(BytesIO(response.data))
        self.assertEqual(book.sheetnames, ["By Team", "By Level", "By Name"])
        for sheet in book:
            row = next(row for row in sheet.rows if "Primary One" in str(row[0].value))
            self.assertEqual(len(row), 30)
            self.assertEqual([row[day + 1].value for day in (3, 4, 5, 9, 10, 16, 28)],
                             ["N", "SL", "SL", None, "U", "N", "N"])
            self.assertIsNone(row[17].comment)
            self.assertIn("2027-03-01", row[29].comment.text)
        summary = next(row for row in book["By Level"].values if row[0] == "% Available (1A/1B)")
        self.assertEqual((summary[10], summary[29]), ("100%", "50%"))

    def test_legacy_calendar_bookmark_opens_combined_month(self):
        with self.case.capture_writes() as writes:
            response = self.client.get("/cohort_availability?year=2027&month=2&surgeon_id=1&cohort=g2",
                                       follow_redirects=True)
        self.assertEqual(writes, [])
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.request.path, "/availability")
        self.assertEqual(response.request.args["month"], "2")
        self.assertEqual(response.request.args["cohort"], "g2")
        self.assertIn(b'id="rqMonthGrid"', response.data)
        self.assertIn(b'id="rqRequestForm"', response.data)

    def test_public_save_is_idempotent_and_keeps_month_and_group(self):
        days = ["2027-02-01", "2027-01-31", "2027-02-01"]
        response = self.submit(days)
        self.assertEqual(response.status_code, 302)
        self.assertEqual(parse_qs(urlsplit(response.location).query), {
            "surgeon_id": ["1"], "year": ["2027"], "month": ["2"], "cohort": ["g2"],
        })
        self.assertEqual(self.submit(days).status_code, 302)
        self.assertEqual(self.requests(), [("study_leave", "2027-01-31"), ("study_leave", "2027-02-01")])
        with self.case.capture_writes() as writes:
            availability = self.client.get("/cohort_availability_data?start=2027-01-30&end=2027-02-02").get_json()
        self.assertEqual(writes, [])
        day = availability["days"]["2027-01-30"]["g1"]
        self.assertEqual(day["available_count"], 1)
        self.assertEqual(day["available_ids"], [2])
        self.assertEqual(day["unavailable_names"], ["Primary One"])

    def test_invalid_dates_types_and_surgeons_do_not_save_partial_requests(self):
        self.submit(["2027-02-01", "2027-02-30"])
        self.submit(["2027-02-01"], request_type="automatic")
        self.submit(["2027-02-01"], surgeon_id=5678)
        self.assertEqual(self.requests(), [])

    def test_deadline_blocks_only_next_month_and_keeps_admin_override(self):
        with self.case.engine.begin() as connection:
            connection.execute(text(
                "INSERT INTO global_config (key,value) VALUES ('enable_unavail_deadline','1') "
                "ON CONFLICT (key) DO UPDATE SET value=EXCLUDED.value"
            ))
        with patch.object(request_calendar, "_hong_kong_now", return_value=datetime(2027, 1, 24, 10)):
            self.submit(["2027-02-01", "2027-03-01"])
            self.assertEqual(self.requests(), [])
            self.submit(["2027-03-01"])
            self.assertEqual(self.requests(), [("study_leave", "2027-03-01")])
            self.case.login()
            self.token = self.case.csrf_token
            self.submit(["2027-02-01"])
        self.assertEqual(self.requests(), [("study_leave", "2027-02-01"), ("study_leave", "2027-03-01")])

    def test_request_writes_require_csrf(self):
        self.assertEqual(self.submit(["2027-02-01"], csrf_token="").status_code, 400)
        self.assertEqual(self.client.post("/delete_availability").status_code, 400)
        self.assertEqual(self.requests(), [])


if __name__ == "__main__":
    unittest.main()
