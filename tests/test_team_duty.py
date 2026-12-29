import json
import re
import unittest
from datetime import date
from unittest.mock import patch

from sqlalchemy import create_engine, text
from werkzeug.datastructures import MultiDict

import helper
import team_duty
from app import create_app


SURGEONS = [
    {"id": 1, "name": "Alex", "team": "Team 1", "call_levels": "1A,1B"},
    {"id": 2, "name": "Blair", "team": "Team 1", "call_levels": "2B,3"},
    {"id": 3, "name": "Casey", "team": "Team 2", "call_levels": "2A"},
]


class TeamDutyTests(unittest.TestCase):
    def setUp(self):
        self.state = team_duty.empty_roster()

    def month(self, month=date(2027, 1, 1), *, calls=None, prior=None, availability=None):
        return team_duty.build_month(
            1, month, self.state, SURGEONS, availability or {}, calls or {}, prior or {},
        )

    def test_published_calls_generate_one_next_day_rest_across_year_boundary(self):
        self.state["settings"]["rest_skip"] = [5]
        roster = self.month(
            calls={
                "2027-01-01": {"1A": "Alex", "2A": "Casey", "2B": "Blair"},
                "2027-01-03": {"1A": 1},
            },
            prior={"2026-12-31": {"1A": "Alex", "1B": "Alex"}},
        )
        friday, saturday, sunday, monday = roster["rows"][:4]
        self.assertEqual(friday["calls"], {"1A": "1", "2B": "2"})
        self.assertEqual([(item["name"], item["session"]) for item in friday["rest"]], [("Alex", "PM")])
        self.assertEqual(friday["manpower"], {"junior": {"AM": 1, "PM": 0}, "senior": {"AM": 1, "PM": 1}})
        self.assertIn("1", friday["conflicts"])
        self.assertFalse(saturday["rest"])
        self.assertFalse(sunday["rest"])
        self.assertEqual([item["name"] for item in monday["rest"]], ["Alex"])
        self.assertFalse(monday["conflicts"])
        self.assertEqual(roster["members"][0]["totals"]["post"], 2)

    def test_membership_dates_and_imported_requests_change_manpower(self):
        self.state["extras"]["duty-one"] = {
            "name": "Drew", "group": "junior", "start": "2027-01-02", "archived": "2027-01-05",
        }
        person = {"id": "duty-one", "name": "Drew"}
        self.state["entries"]["am-leave"] = team_duty.make_entry(person, "comp", "AM", "2027-01-02")
        self.state["entries"]["round"] = team_duty.make_entry(person, "duty", "PM", "2027-01-02", "rounds")
        self.state["entries"]["archived"] = team_duty.make_entry(person, "duty", "Full day", "2027-01-05", "rounds")
        roster = self.month(availability={
            1: [{"date": "2027-01-02", "request_type": "no_call"}],
            2: [{"date": date(2027, 1, 2), "request_type": "study_leave"}],
        })
        rows = roster["rows"]
        self.assertEqual(rows[0]["manpower"]["junior"], {"AM": 1, "PM": 1})
        self.assertEqual(rows[1]["manpower"], {"junior": {"AM": 1, "PM": 2}, "senior": {"AM": 0, "PM": 0}})
        self.assertEqual(rows[1]["duties"]["rounds"][0]["name"], "Drew")
        self.assertFalse(rows[4]["duties"]["rounds"])
        self.assertEqual(roster["directory"]["duty-one"]["totals"]["comp"], 1)
        tracker = {person["name"]: person["counts"] for person in roster["duty_tracker"]}
        self.assertEqual(tracker["Drew"], {"rounds": 1, "procedures": 0})

    def test_recurring_duties_span_months_and_edit_one_occurrence(self):
        person = {"id": "1", "name": "Alex"}
        for key, pattern in (("weekly", "weekly"), ("monthly", "monthly"), ("nth", "nth")):
            self.state["entries"][key] = team_duty.make_entry(person, "duty", "AM", "2027-01-31", "rounds", pattern)
        february = date(2027, 2, 1)
        march = date(2027, 3, 1)
        self.assertEqual(sum(len(row["duties"]["rounds"]) for row in self.month(february)["rows"]), 4)
        self.assertEqual(sum(len(row["duties"]["rounds"]) for row in self.month(march)["rows"]), 5)
        form = MultiDict({"entry": "weekly", "occurrence": "2027-02-07", "date": "2027-02-07",
                          "scope": "once", "kind": "duty", "member": "1", "session": "PM",
                          "repeat": "weekly", "duty_column": "procedures"})
        team_duty.edit_roster(self.state, self.month(february), february, "assignment", form)
        roster = self.month(february)
        self.assertFalse(roster["rows"][6]["duties"]["rounds"])
        self.assertEqual(roster["rows"][6]["duties"]["procedures"][0]["session"], "PM")
        self.assertTrue(roster["rows"][13]["duties"]["rounds"])
        tracker = {person["name"]: person["counts"] for person in roster["duty_tracker"]}
        self.assertEqual(tracker, {"Alex": {"rounds": 3, "procedures": 1}, "Blair": {"rounds": 0, "procedures": 0}})

    def test_comp_leave_respects_rest_preferences_and_minimums(self):
        self.state["extras"]["duty-one"] = {
            "name": "Drew", "group": "junior", "start": "2027-01-01", "archived": None,
        }
        self.state["settings"]["weekdays"] = ["avoid"] * 7
        self.state["settings"]["minimums"] = {"junior": 1, "senior": 1}
        # Friday is preferred for Alex, Monday allowed. Rest removes Friday PM.
        self.state["profiles"]["1"] = {"weekdays": ["allow", "inherit", "inherit", "inherit",
                                                     "prefer", "inherit", "inherit"]}
        self.state["targets"]["2027-01"] = {"1": {"post": 0, "comp": 2}, "2": {"post": 0, "comp": 2}}
        roster = self.month(prior={"2026-12-31": {"1A": "Alex"}})
        suggested, unplaced = team_duty.plan_comp_leave(roster, self.state["settings"])
        self.assertEqual({item["member"] for item in suggested}, {"1"})
        self.assertEqual(unplaced, {"2": 2})
        self.assertEqual(sum(len(team_duty.SESSIONS[item["session"]]) for item in suggested), 2)
        for item in suggested:
            self.assertEqual(date.fromisoformat(item["date"]).weekday(), 4)
            self.assertNotEqual(item["date"], "2027-01-01")

    def test_comp_leave_prefers_better_manpower_over_a_preferred_weekday(self):
        extra = {"id": "duty-one", "name": "Drew", "group": "junior", "start": "2027-01-01", "archived": None}
        self.state["extras"][extra["id"]] = extra
        self.state["entries"]["leave"] = team_duty.make_entry(extra, "leave", "Full day", "2027-01-01")
        self.state["settings"]["weekdays"] = ["allow", "avoid", "avoid", "avoid", "prefer", "avoid", "avoid"]
        self.state["targets"]["2027-01"] = {"1": {"post": 0, "comp": 2}}
        roster = self.month()
        roster["rows"] = [roster["rows"][0], roster["rows"][3]]

        suggested, unplaced = team_duty.plan_comp_leave(roster, self.state["settings"])

        self.assertEqual(suggested, [{"member": "1", "session": "Full day", "date": "2027-01-04"}])
        self.assertFalse(unplaced)

    def test_comp_leave_spreads_reductions_across_both_manpower_groups(self):
        self.state["settings"]["weekdays"] = ["allow", "avoid", "avoid", "avoid", "prefer", "avoid", "avoid"]
        self.state["targets"]["2027-01"] = {"1": {"post": 0, "comp": 2}, "2": {"post": 0, "comp": 2}}
        roster = self.month()
        roster["rows"] = [roster["rows"][0], roster["rows"][3]]

        suggested, unplaced = team_duty.plan_comp_leave(roster, self.state["settings"])

        self.assertFalse(unplaced)
        self.assertEqual({item["date"] for item in suggested}, {"2027-01-01", "2027-01-04"})
        preview = team_duty.comp_preview(roster, suggested, unplaced, "test-token")
        for item in preview["entries"]:
            for session in ("AM", "PM"):
                self.assertEqual(sum(counts[session] for counts in item["before"].values()), 2)
                self.assertEqual(sum(counts[session] for counts in item["manpower"].values()), 1)


class TeamDutyRouteTests(unittest.TestCase):
    url = "/team-duty/1?period=2027-01"

    def setUp(self):
        engine = create_engine("sqlite:///:memory:")
        self.addCleanup(engine.dispose)
        engine_patch = patch.object(helper, "ENGINE", engine)
        engine_patch.start()
        self.addCleanup(engine_patch.stop)
        self.app = create_app(initialize_db=True)
        self.app.testing = True
        self.client = self.app.test_client()
        with engine.begin() as db:
            db.execute(text(
                "INSERT INTO surgeons (id, name, team, call_levels) VALUES (:id, :name, :team, :call_levels)"
            ), SURGEONS)
            versions = [
                {"year": 2026, "month": 12, "version": 1, "published": True,
                 "schedule": json.dumps({"2026-12-31": {"1A": "Alex"}})},
                {"year": 2027, "month": 1, "version": 1, "published": True,
                 "schedule": json.dumps({"2027-01-01": {"3": "Blair"}})},
                {"year": 2027, "month": 1, "version": 2, "published": False,
                 "schedule": json.dumps({"2027-01-03": {"1A": "Alex"}})},
            ]
            db.execute(text(
                "INSERT INTO saved_schedule_versions (year, month, version, schedule_data, published) "
                "VALUES (:year, :month, :version, :schedule, :published)"
            ), versions)

    def authenticate(self):
        with self.client.session_transaction() as session:
            session["is_admin_logged_in"] = True
        page = self.client.get(self.url)
        self.assertEqual(page.status_code, 200)
        self.csrf = re.search(rb'name="csrf-token" content="([^"]+)"', page.data)[1].decode()
        return page

    def post(self, action, revision, **data):
        return self.client.post(self.url, data={"action": action, "revision": revision,
                                                "csrf_token": self.csrf, **data})

    def test_authorization_published_only_and_stale_update(self):
        self.assertIn("/admin_login", self.client.get(self.url).location)
        page = self.authenticate()
        self.assertEqual(self.client.post(self.url, data={"action": "targets", "revision": 0}).status_code, 400)
        self.assertIn(b"Rest PM", page.data)
        self.assertNotIn(b"Casey", page.data)
        self.assertNotIn(b"v2", page.data)
        self.assertEqual(self.post("column", 0, name="Endoscopy").status_code, 302)
        self.assertEqual(self.post("column", 0, name="Stale column").status_code, 302)
        page = self.client.get(self.url)
        self.assertIn(b"Endoscopy", page.data)
        self.assertNotIn(b"Stale column", page.data)
        self.assertNotIn(b"Endoscopy", self.client.get("/team-duty/2?period=2027-01").data)
        self.assertEqual(self.client.get("/team-duty/5").status_code, 404)

    def test_duty_tracker_shows_custom_column_counts_for_the_selected_month(self):
        self.authenticate()
        self.post("column", 0, name="Endoscopy")
        with self.app.app_context():
            column = team_duty.load_roster(1)[1]["columns"][-1]["id"]
        self.post("assignment", 1, occurrence="2027-01-04", date="2027-01-04", kind="duty",
                  member="1", session="Full day", duty_column=column, repeat="monthly")
        chart = self.client.get(self.url).data.split(b'id="duty-tracker"', 1)[1].split(b"</section>", 1)[0]
        self.assertIn(b"Endoscopy", chart)
        self.assertRegex(chart, rb"Alex</th>\s*<td>0</td>\s*<td>0</td>\s*<td>1</td>")
        self.assertRegex(chart, rb"Blair</th>\s*<td>0</td>\s*<td>0</td>\s*<td>0</td>")

    def test_comp_leave_preview_apply_and_repeat(self):
        self.authenticate()
        self.post("targets", 0, post_1=1, comp_1=1, post_2=0, comp_2=0)
        page = self.post("preview_comp", 1)
        self.assertEqual(page.status_code, 200)
        token = re.search(rb'name="token" value="([^"]+)"', page.data)[1].decode()
        with self.app.app_context():
            self.assertEqual(team_duty.load_roster(1)[1]["entries"], {})
        self.assertEqual(self.post("apply_comp", 1, token=token).status_code, 302)
        with self.app.app_context():
            revision, state = team_duty.load_roster(1)
            self.assertEqual(revision, 2)
            self.assertEqual(len(state["entries"]), 1)
        self.assertIn(b"No new compensatory leave assignments", self.post("preview_comp", 2).data)

    def test_republished_calls_invalidate_pending_preview(self):
        self.authenticate()
        self.post("targets", 0, post_1=1, comp_1=1, post_2=0, comp_2=0)
        page = self.post("preview_comp", 1)
        token = re.search(rb'name="token" value="([^"]+)"', page.data)[1].decode()
        with helper.ENGINE.begin() as db:
            db.execute(text("UPDATE saved_schedule_versions SET published = (version = 2) WHERE year = 2027"))
        self.assertEqual(self.post("apply_comp", 1, token=token).status_code, 302)
        with self.app.app_context():
            self.assertEqual(team_duty.load_roster(1)[1]["entries"], {})
        self.assertIn(b"published calls changed", self.client.get(self.url).data)
