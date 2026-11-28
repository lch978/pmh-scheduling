"""Database-isolated regressions for monthly policy helpers and prior history."""
import datetime
import os
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch
from sqlalchemy import create_engine

os.environ["DATABASE_URL"] = "sqlite:///:memory:"

import helper


SURGEONS = [
    {"id": 1, "name": "Primary", "call_levels": "1A,1B", "nlth": False},
    {"id": 2, "name": "Supervised", "call_levels": "2A", "nlth": False},
    {"id": 3, "name": "Urologist", "call_levels": "Urology", "nlth": False},
]


class PriorContextTests(unittest.TestCase):
    def context(self, published=None, saved=None, **kwargs):
        with patch.object(helper, "get_published_schedule_version", return_value=published) as publication, \
             patch.object(helper, "get_prior_last_two", return_value=saved or {"m2": {}, "m1": {}}):
            result = helper.resolve_prior_context(2027, 1, SURGEONS, **kwargs)
            publication.assert_called_once_with(2026, 12)
            return result

    def test_published_previous_year_loads_last_two_and_weekend_history(self):
        result = self.context(published={
            "2026-12-26": {"1A": "Primary"},
            "2026-12-30": {"2A": "Supervised"},
            "2026-12-31": {"1A": "Primary"},
            "__solver_mode__": "monthly_policy",
        })
        self.assertFalse(result["needs_confirmation"])
        self.assertEqual(result["schedule"]["2026-12-30"]["2A"], "Supervised")
        self.assertEqual(set(result["schedule"]), {"2026-12-30", "2026-12-31"})
        self.assertIn("2026-12-26", result["previous_weekend_schedule"])
        self.assertTrue(result["published_available"])
        self.assertEqual(result["errors"], [])

    def test_missing_history_requires_explicit_confirmation_per_date(self):
        missing = self.context()
        self.assertEqual(missing["missing_dates"], ["2026-12-30", "2026-12-31"])
        self.assertTrue(missing["needs_confirmation"])
        partial = self.context(confirmed_empty={"m2": True})
        self.assertEqual(partial["missing_dates"], ["2026-12-31"])
        complete = self.context(confirmed_empty=True)
        self.assertFalse(complete["needs_confirmation"])
        self.assertTrue(complete["previous_weekend_history_missing"])
        self.assertTrue(all(v is None for v in complete["schedule"]["2026-12-30"].values()))

    def test_saved_sentinel_is_not_a_surgeon_assignment(self):
        result = self.context(saved={"m2": {"__confirmed_empty__": True}, "m1": {"2A": 2}})
        self.assertFalse(result["needs_confirmation"])
        self.assertNotIn("__confirmed_empty__", result["schedule"]["2026-12-30"])
        self.assertEqual(result["schedule"]["2026-12-31"]["2A"], "Supervised")
        self.assertEqual(result["sources"]["2026-12-30"], "confirmed_empty")

    def test_manual_corrections_overlay_publication_and_clear_explicit_roles(self):
        result = self.context(
            published={"2026-12-30": {"1A": "Primary", "2A": "Supervised"}, "2026-12-31": {}},
            saved={"m2": {"1A": None}, "m1": {}},
            overrides={"2026-12-30": {"Urology": 3}},
        )
        day = result["schedule"]["2026-12-30"]
        self.assertIsNone(day["1A"])
        self.assertEqual(day["2A"], "Supervised")
        self.assertEqual(day["Urology"], "Urologist")
        self.assertEqual(result["sources"]["2026-12-30"], "manual")
        self.assertEqual(result["previous_weekend_schedule"]["2026-12-30"], day)

    def test_unknown_manual_id_and_wrong_dates_are_reported(self):
        result = self.context(overrides={"m1": {"1A": 999}, "2027-01-01": {"2A": 2}})
        self.assertTrue(result["errors"])
        self.assertTrue(result["needs_confirmation"])
        self.assertNotIn("2027-01-01", result["schedule"])

    def test_retired_published_names_do_not_invalidate_current_history(self):
        result = self.context(published={"2026-12-30": {"1A": "Retired"}, "2026-12-31": {}})
        self.assertEqual(result["errors"], [])
        self.assertEqual(result["schedule"]["2026-12-30"]["1A"], "Retired")

    def test_published_lookup_does_not_fall_back_to_draft(self):
        db = Mock()
        db.execute.return_value.mappings.return_value.fetchone.return_value = None
        with patch.object(helper, "get_db", return_value=db), patch.object(helper, "sql_true", return_value="1"):
            self.assertIsNone(helper.get_published_schedule_version(2026, 12))
        self.assertEqual(db.execute.call_count, 1)
        self.assertIn("published = 1", str(db.execute.call_args.args[0]))

    def test_confirmation_roundtrip_without_schema_change(self):
        engine = create_engine("sqlite:///:memory:")
        with engine.connect() as db:
            db.exec_driver_sql("CREATE TABLE prior_last_two (year INTEGER, month INTEGER, m2 TEXT, m1 TEXT, updated_at TEXT, PRIMARY KEY (year, month))")
            db.commit()
            with patch.object(helper, "get_db", return_value=db):
                self.assertEqual(helper.get_prior_last_two(2027, 1), {"m2": {}, "m1": {}})
                db.commit()  # The route finishes its read transaction before this helper.
                helper.save_prior_last_two(2027, 1, {"__confirmed_empty__": True}, {"2A": 2})
                restored = helper.get_prior_last_two(2027, 1)
                self.assertIs(restored["m2"]["__confirmed_empty__"], True)
                self.assertEqual(restored["m1"], {"2A": 2})
        engine.dispose()


class MonthlyCountsTests(unittest.TestCase):
    def test_actual_day_counts_deduplicate_multiple_roles_and_count_exceptional_primary(self):
        schedule = {
            "2027-01-01": {"1A": "Primary", "1B": "Primary", "Urology": "Primary"},
            "2027-01-02": {"1A": 2, "2A": 2},
        }
        counts, level1 = helper.accumulate_name_schedule_counts(schedule, SURGEONS)
        self.assertEqual(counts[1]["_actual_call_days"], 1)
        self.assertEqual(counts[1]["1B"], 1)
        self.assertEqual(level1[1], 1)
        self.assertEqual(helper.cohort_balance_count_for_sid("g2", 2, counts, level1, set(), set()), 1)

    def test_credit_counts_distinct_leave_dates_not_duplicate_rows(self):
        requests = {1: [
            {"date": "2027-01-01", "request_type": "unavailable"},
            {"date": datetime.date(2027, 1, 1), "request_type": "study_leave"},
            {"date": "2027-01-02", "request_type": "no_call"},
        ]}
        credits = helper.compute_unavailability_credit_by_surgeon(SURGEONS, requests,
                                                                  ["2027-01-01", "2027-01-02"], 2)
        self.assertEqual(credits[1], 0)

    def test_availability_derives_cross_year_no_call_without_removing_explicit_request(self):
        rows = [SimpleNamespace(_mapping={"surgeon_id": 1, "request_type": "study_leave", "date": "2027-01-01"}),
                SimpleNamespace(_mapping={"surgeon_id": 1, "request_type": "no_call", "date": "2026-12-31"})]
        db = Mock()
        db.execute.return_value.fetchall.return_value = rows
        with patch.object(helper, "get_db", return_value=db):
            requests = helper.get_availability_requests()
            explicit = helper.get_availability_requests(include_derived=False)
            db.execute.return_value.fetchall.return_value = rows[1:]
            after_leave_removed = helper.get_availability_requests()
            db.execute.return_value.fetchall.return_value = rows[:1]
            automatic_only = helper.get_availability_requests()
        day_requests = [r for r in requests[1] if r["date"] == "2026-12-31"]
        self.assertEqual(len(day_requests), 1)
        self.assertFalse(day_requests[0].get("automatic"))
        self.assertEqual(day_requests[0]["derived_sources"][0]["date"], "2027-01-01")
        self.assertEqual(len(explicit[1]), 2)
        self.assertEqual(after_leave_removed[1], [{"date": "2026-12-31", "request_type": "no_call"}])
        automatic = next(r for r in automatic_only[1] if r["date"] == "2026-12-31")
        self.assertTrue(automatic["automatic"])

    def test_availability_cohorts_exclude_nlth_and_retain_broad_g2(self):
        surgeons = SURGEONS + [{"id": 4, "name": "Away", "call_levels": "1A,1B", "nlth": True}]
        cohorts = helper.get_g1_g4_cohorts(surgeons)
        by_key = {c["key"]: {m["id"] for m in c["members"]} for c in cohorts}
        self.assertEqual(by_key["g1"], {1})
        self.assertEqual(by_key["g2"], {2})

    def test_monthly_display_never_reads_historical_fairness(self):
        with patch.object(helper, "get_published_schedule_version", side_effect=AssertionError("history not needed")):
            display = helper.build_monthly_cohort_display(
                2027, 1, {"2027-01-01": {"1A": "Supervised"}}, SURGEONS, availability={}, config={})
        self.assertEqual(display["period"], "monthly")
        self.assertEqual(display["months_included"], [])
        g2 = next(c for c in display["cards"] if c["key"] == "g2a")
        self.assertEqual(g2["members"][0]["month"], 1)

    def test_monthly_display_places_dual_qualified_2a_calls_in_2b_balance(self):
        surgeons = SURGEONS + [
            {"id": 4, "name": "Independent", "call_levels": "2A,2B", "nlth": False},
            {"id": 5, "name": "Supervisor", "call_levels": "2B", "nlth": False},
            {"id": 6, "name": "Third subgroup", "call_levels": "2B,3", "nlth": False},
        ]
        display = helper.build_monthly_cohort_display(2027, 1, {
            "2027-01-01": {"1A": "Supervised", "2A": "Independent", "2B": "Supervisor"},
            "2027-01-04": {"2A": "Independent", "3": "Third subgroup"},
        }, surgeons, availability={}, config={})
        cards = {card["key"]: card for card in display["cards"]}
        self.assertNotIn("g2", cards)
        self.assertEqual({m["surgeon_id"] for m in cards["g2a"]["members"]}, {2})
        self.assertEqual({m["surgeon_id"] for m in cards["g2b"]["members"]}, {4, 5})
        self.assertEqual({m["surgeon_id"]: m["month"] for m in cards["g2b"]["members"]}, {4: 2, 5: 1})
        self.assertEqual(cards["g2a"]["members"][0]["month"], 1)
        self.assertEqual({m["surgeon_id"] for m in cards["g3"]["members"]}, {6})

    def test_effective_config_does_not_overwrite_stored_values(self):
        stored = {"enable_horizon_fairness": "1", "fairness_cap_uses_credit": "0", "max_weekend_calls": "4"}
        with patch.object(helper, "get_raw_global_config", return_value=stored):
            effective = helper.get_global_config()
        self.assertEqual(stored["fairness_cap_uses_credit"], "0")
        self.assertEqual(effective["fairness_cap_uses_credit"], "1")
        self.assertEqual(str(effective["max_weekend_calls"]), "4")


if __name__ == "__main__":
    unittest.main()
