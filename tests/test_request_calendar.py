"""Unified request page integration tests against a disposable database."""

from datetime import datetime
from io import BytesIO
import json
import unittest
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

from sqlalchemy import text
from openpyxl import load_workbook

import test_workspace_api as fixtures
import request_calendar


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

    def submit(self, dates, **fields):
        data = {"surgeon_id": 1, "request_type": "study_leave", "selected_dates": json.dumps(dates),
                "year": 2027, "month": 2, "cohort": "g2", "csrf_token": self.token}
        return self.client.post("/availability", data={**data, **fields})

    def remove(self, *entries):
        return self.client.post("/delete_availability", data={
            "surgeon_id": 1, "year": 2027, "month": 2, "csrf_token": self.token,
            "delete_requests": json.dumps(entries),
        })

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
