"""Unified request page integration tests against a disposable database."""

from datetime import datetime
import json
import unittest
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

from sqlalchemy import text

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
